"""SQLite-backed Mock workflow orchestration sharing the Worker task ledger.

V2.3.1 reliability hardening:

* every execution gets a unique ``attempt_id`` and a monotonic per-task fencing
  token (``generation``); a result is accepted only while that attempt still owns
  the token and an active lease;
* late, duplicate, superseded or cancelled results are rejected and can never
  overwrite a newer attempt or the current task state;
* leases renew only with the same attempt/generation/agent identity;
* an abandoned lease (deadline passed, owner process gone) is recovered with an
  explicit policy instead of assuming the old process stopped;
* adapters can declare external side effects; unconfirmed non-idempotent effects
  block automatic retry and require an operator reconciliation decision;
* a rework whose original writer is offline/disabled/de-authorized is handed to
  an eligible substitute with a persisted handoff record, or visibly waits.
"""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
import re
from time import time
from uuid import uuid4
import weakref

from .service import ACTOR, APIError, PROJECT
from .v23_adapter import Assignment, MockAdapter, Outcome
from .v23_agents import AgentRegistry, json_text
from .v23_schema import migrate_extension
from .v231_reliability import (
    FENCE_CANCELLED, FENCE_IDLE, FENCE_RECONCILIATION, FENCE_TERMINAL,
    LeaseHandle, accept_handoff, active_lease, adopt_legacy_lease, attach_attempt,
    close_lease, ensure as ensure_reliability, effect as effect_row, effect_view,
    fence, insert_effect, insert_handoff, insert_lease, lease, lease_view, mark_fence,
    next_generation, process_alive, resolve_effect, task_handoffs,
    unresolved_non_idempotent,
)


ATTEMPTS = 2
CYCLES = 2
PENDING = {"queued": "write", "rework": "write", "awaiting_review": "review"}
SCENARIOS = {"standard", "failure_once"}
STATES = ("queued", "awaiting_approval", "awaiting_reassignment", "running",
          "awaiting_review", "rework", "needs_reconciliation", "succeeded", "failed", "cancelled")
TERMINAL_STATES = {"succeeded", "failed", "cancelled"}
REASSIGN_STATES = {"queued", "rework", "awaiting_reassignment"}
HEALTH_BLOCKING = {"DEGRADED", "RECOVERY_REQUIRED", "INTEGRITY_FAILED"}
EFFECT_KEY = re.compile(r"[A-Za-z0-9_.-]{1,64}")
RECOVERY_EVENT = {"DEADLINE": "execution.lease_expired", "INTERRUPTED": "execution.lease_interrupted"}


class Orchestrator:
    # Same-process live instances, so a simulated restart can tell "another live
    # Orchestrator on this database" from "a closed store that must be recovered".
    _instances = {}

    def __init__(self, platform, adapter=None, clock=time, timeout=15):
        self.platform = platform
        self.engine = platform.engine
        self.store = self.engine.store
        self.adapter = adapter if adapter is not None else MockAdapter()
        self.clock, self.timeout = clock, timeout
        self.instance_id = uuid4().hex
        self.owner_pid = os.getpid()
        report = migrate_extension(self.store, self.clock())
        self.migration = report if isinstance(report, dict) else {"status": "HEALTHY"}
        self.health = self.migration.get("status", "HEALTHY")
        self.write_blocked = self.health in HEALTH_BLOCKING
        # Legacy demo endpoints share this database; they honour the same gate.
        self.store.v231_write_blocked = self.write_blocked
        self.store.v231_health = self.health
        self.reliability_ready = False
        if not self.write_blocked:
            ensure_reliability(self.store, self.clock())
            self.reliability_ready = True
        self._register()
        self.agents = AgentRegistry(clock, self._audit)
        marker = ACTOR.set("system:seed")
        try:
            with self.transaction() as conn:
                self.agents.seed(conn)
        finally:
            ACTOR.reset(marker)
        if self.reliability_ready:
            self.recover()

    # ------------------------------------------------------------- lifecycle
    def _register(self):
        key = str(self.store.db_path)
        self._instances.setdefault(key, weakref.WeakSet()).add(self)

    @classmethod
    def _live_instance(cls, key, instance_id):
        for item in list(cls._instances.get(key, ())):
            if item.instance_id == instance_id and item.store._conn is not None:
                return True
        return False

    def _live_owner(self, row):
        if row["owner_instance"] == self.instance_id:
            return True
        if row["owner_pid"] == self.owner_pid:
            return self._live_instance(str(self.store.db_path), row["owner_instance"])
        return process_alive(row["owner_pid"])

    def ensure_writable(self):
        if self.write_blocked:
            raise APIError(503, "MIGRATION_" + self.health + "_READ_ONLY")

    @contextmanager
    def transaction(self):
        with self.store.transaction():
            yield self.store._conn

    def _audit(self, conn, task_id, event, detail, actor=None):
        conn.execute("INSERT INTO v23_audit(project,task_id,actor,event,detail,at) VALUES(?,?,?,?,?,?)",
                     (PROJECT, task_id, actor or ACTOR.get(), event, json_text(detail), self.clock()))

    def _owned(self, conn, task_id):
        row = conn.execute(
            """SELECT w.* FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
               WHERE w.task_id=? AND w.project=? AND d.project=w.project""",
            (task_id, PROJECT)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return row

    def _state(self, conn, task_id, state):
        conn.execute("UPDATE v23_workflows SET state=?, updated_at=? WHERE task_id=?",
                     (state, self.clock(), task_id))

    # --------------------------------------------------------- recovery pass
    def recover(self):
        """Recover leases that cannot still be owned by a live execution.

        Policy (documented in the V2.3.1 lease review):

        * deadline passed -> the attempt is resolved as timed out, as before;
        * deadline intact but owner process/instance gone -> the attempt is marked
          ``interrupted`` and the task becomes claimable again; the old adapter is
          not assumed to have stopped, so a declared non-idempotent external effect
          makes the task wait for reconciliation instead of a blind retry;
        * a live owner on another process/instance keeps its lease untouched.
        """
        with self.transaction() as conn:
            now = self.clock()
            for row in conn.execute(
                    "SELECT * FROM v231_leases WHERE state='leased' ORDER BY created_at").fetchall():
                if row["deadline"] <= now:
                    self._resolve_lease(conn, row, Outcome(error="EXECUTION_TIMEOUT"),
                                        recovered="DEADLINE")
                elif not self._live_owner(row):
                    self._resolve_lease(conn, row, Outcome(error="EXECUTION_INTERRUPTED"),
                                        recovered="INTERRUPTED")
            rows = conn.execute(
                """SELECT * FROM v23_executions e WHERE e.state='running' AND NOT EXISTS(
                   SELECT 1 FROM v231_leases l WHERE l.attempt_id=e.id) ORDER BY e.started_at""").fetchall()
            for row in rows:
                generation = next_generation(conn, row["task_id"], now)
                adopted = adopt_legacy_lease(conn, row, generation, now)
                attach_attempt(conn, row["task_id"], row["id"], now)
                self._audit(conn, row["task_id"], "execution.lease_adopted",
                            {"attempt_id": row["id"], "generation": generation})
                if adopted["deadline"] <= now:
                    self._resolve_lease(conn, adopted, Outcome(error="EXECUTION_TIMEOUT"),
                                        recovered="DEADLINE")
                else:
                    self._resolve_lease(conn, adopted, Outcome(error="EXECUTION_INTERRUPTED"),
                                        recovered="INTERRUPTED")

    # --------------------------------------------------------------- submit
    def create(self, key, data):
        self.ensure_writable()
        title = data.get("title")
        approval = data.get("approval_required", False)
        scenario = data.get("scenario", "standard")
        task_type = data.get("task_type", "python")
        if (set(data) - {"title", "approval_required", "scenario", "task_type"}
                or not isinstance(title, str) or not 1 <= len(title.strip()) <= 120
                or any(0xD800 <= ord(char) <= 0xDFFF for char in title)
                or type(approval) is not bool or not isinstance(scenario, str)
                or scenario not in SCENARIOS or task_type != "python"):
            raise APIError(400, "INVALID_WORKFLOW")
        title = title.strip()
        fingerprint = hashlib.sha256(json_text([title, approval, scenario, task_type]).encode()).hexdigest()
        key_hash = hashlib.sha256(key.encode("ascii")).hexdigest()
        with self.transaction() as conn:
            old = conn.execute(
                "SELECT task_id,fingerprint FROM v23_workflows WHERE project=? AND request_key=?",
                (PROJECT, key_hash)).fetchone()
            if old:
                existing = self._owned(conn, old["task_id"])
                if old["fingerprint"] != fingerprint:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT")
                return self._view(existing), True
            task, _ = self.platform.submit(key_hash, "review" if approval else "noop",
                                           namespace="workflow")
            task_id = task["task_id"]
            state = "awaiting_approval" if approval else "queued"
            now = self.clock()
            conn.execute(
                """INSERT INTO v23_workflows(task_id,project,request_key,fingerprint,title,task_type,
                   scenario,state,approval_required,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, PROJECT, key_hash, fingerprint, title, task_type, scenario, state, approval, now, now))
            mark_fence(conn, task_id, FENCE_IDLE, now)
            self._audit(conn, task_id, "workflow.created", {"state": state})
            return self._view(self._owned(conn, task_id)), False

    def approve(self, task_id, approved, revision):
        self.ensure_writable()
        with self.transaction() as conn:
            row = self._owned(conn, task_id)
            if row["state"] != "awaiting_approval":
                raise APIError(409, "NOT_AWAITING_APPROVAL")
            self.engine.grant_approval(task_id, ACTOR.get(), approved=approved,
                                       expected_revision=revision)
            self._state(conn, task_id, "queued" if approved else "failed")
            mark_fence(conn, task_id, FENCE_IDLE if approved else FENCE_TERMINAL, self.clock())
            self._audit(conn, task_id, "approval.granted" if approved else "approval.rejected", {})
            return self._view(self._owned(conn, task_id))

    # --------------------------------------------------------------- cancel
    def cancel(self, task_id, reason="TASK_CANCELLED"):
        """Explicit cancellation state plus lease and effect bookkeeping."""
        self.ensure_writable()
        if not isinstance(reason, str) or not 1 <= len(reason) <= 64:
            raise APIError(400, "INVALID_CANCEL_REASON")
        with self.transaction() as conn:
            row = self._owned(conn, task_id)
            if row["state"] in TERMINAL_STATES:
                raise APIError(409, "TASK_TERMINAL")
            now = self.clock()
            unknown = 0
            for item in conn.execute(
                    "SELECT * FROM v231_side_effects WHERE task_id=? AND idempotent=0 "
                    "AND state IN ('intended','unknown')", (task_id,)).fetchall():
                resolve_effect(conn, item["effect_id"], "unknown", now)
                unknown += 1
            active = active_lease(conn, task_id)
            if active is not None:
                close_lease(conn, active["attempt_id"], "cancelled", now, reason)
                conn.execute("UPDATE v23_executions SET state='cancelled', finished_at=?, error=? "
                             "WHERE id=? AND state='running'", (now, reason, active["attempt_id"]))
                self._audit(conn, task_id, "execution.cancelled",
                            {"attempt_id": active["attempt_id"], "reason": reason})
            mark_fence(conn, task_id, FENCE_CANCELLED, now)
            self._state(conn, task_id, "cancelled")
            task = self.engine.get(task_id)
            if task["state"] not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                self.engine.request_cancel(task_id, reason_code=reason, requested_by=ACTOR.get())
            self._audit(conn, task_id, "workflow.cancelled",
                        {"reason": reason, "unknown_effects": unknown})
            if unknown:
                self._audit(conn, task_id, "workflow.cancelled_with_unknown_effects",
                            {"unknown_effects": unknown, "requires_manual_follow_up": True})
            return self.detail(task_id)

    # ------------------------------------------------------- rework handoff
    def reassign(self, task_id, target_agent, reason=None):
        """Operator-forced rework handoff. Never deletes the original attempt."""
        self.ensure_writable()
        if ACTOR.get().startswith("agent:"):
            raise APIError(403, "SELF_ASSIGNMENT_DENIED")
        if not isinstance(target_agent, str) or not target_agent:
            raise APIError(400, "INVALID_REASSIGNMENT")
        if reason is not None and (not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 120):
            raise APIError(400, "INVALID_REASSIGNMENT")
        with self.transaction() as conn:
            row = self._owned(conn, task_id)
            if row["state"] not in REASSIGN_STATES:
                raise APIError(409, "TASK_NOT_REWORK")
            if target_agent == row["writer_id"]:
                raise APIError(409, "NO_CHANGE")
            available, _why = self.agents.availability(conn, target_agent, row, "write")
            if not available:
                raise APIError(409, "TARGET_AGENT_INELIGIBLE")
            now = self.clock()
            fence_row = fence(conn, task_id)
            resume = (fence_row["blocked_from"] if fence_row is not None
                      and fence_row["blocked_from"] in ("queued", "rework") else "rework")
            text = (reason or "OPERATOR_REASSIGNMENT").strip()
            handoff_id = insert_handoff(
                conn, task_id, PROJECT, row["writer_id"] or "unassigned", target_agent, text,
                "write", row["cycle"], self._last_attempt(conn, task_id, "write"), now,
                detail={"reason": "operator", "from_state": row["state"]})
            conn.execute("UPDATE v23_workflows SET writer_id=? WHERE task_id=?", (target_agent, task_id))
            mark_fence(conn, task_id, FENCE_IDLE, now)
            self._state(conn, task_id, resume)
            self._audit(conn, task_id, "workflow.reassigned_by_operator",
                        {"handoff_id": handoff_id, "source_agent": row["writer_id"],
                         "target_agent": target_agent, "resume_state": resume})
            self._audit(conn, task_id, "handoff.created",
                        {"handoff_id": handoff_id, "source_agent": row["writer_id"],
                         "target_agent": target_agent, "reason": text})
            return self.detail(task_id)

    def _last_attempt(self, conn, task_id, phase):
        value = conn.execute(
            "SELECT MAX(attempt) FROM v23_executions WHERE task_id=? AND phase=?",
            (task_id, phase)).fetchone()[0]
        return value or 0

    def _reassign_pass(self, conn, now):
        rows = conn.execute(
            """SELECT w.* FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
               WHERE w.project=? AND d.project=w.project
               AND w.state IN ('queued','rework','awaiting_reassignment')
               AND w.writer_id IS NOT NULL ORDER BY w.created_at,w.task_id""",
            (PROJECT,)).fetchall()
        for task in rows:
            task_id, writer = task["task_id"], task["writer_id"]
            available, why = self.agents.availability(conn, writer, task, "write")
            if available:
                if task["state"] == "awaiting_reassignment":
                    fence_row = fence(conn, task_id)
                    resume = (fence_row["blocked_from"] if fence_row is not None
                              and fence_row["blocked_from"] in PENDING else "rework")
                    mark_fence(conn, task_id, FENCE_IDLE, now)
                    self._state(conn, task_id, resume)
                    self._audit(conn, task_id, "workflow.reassignment_cleared",
                                {"resume_state": resume, "agent_id": writer})
                continue
            candidate = self.agents.match_substitute(conn, task, "write", exclude=(writer,))
            fence_row = fence(conn, task_id)
            if candidate is None:
                if task["state"] != "awaiting_reassignment":
                    mark_fence(conn, task_id, FENCE_IDLE, now,
                               blocker="NO_ELIGIBLE_WRITER:" + why,
                               blocked_from=task["state"])
                    self._state(conn, task_id, "awaiting_reassignment")
                    self._audit(conn, task_id, "workflow.reassignment_blocked",
                                {"agent_id": writer, "reason": why,
                                 "waiting_for": "ELIGIBLE_WRITER_OR_OPERATOR"})
                continue
            resume = task["state"] if task["state"] in PENDING else (
                fence_row["blocked_from"] if fence_row is not None
                and fence_row["blocked_from"] in PENDING else "rework")
            handoff_id = insert_handoff(
                conn, task_id, PROJECT, writer, candidate, "WRITER_" + why.upper(),
                "write", task["cycle"], self._last_attempt(conn, task_id, "write"), now,
                detail={"reason": why, "from_state": task["state"]})
            conn.execute("UPDATE v23_workflows SET writer_id=? WHERE task_id=?", (candidate, task_id))
            mark_fence(conn, task_id, FENCE_IDLE, now)
            self._state(conn, task_id, resume)
            self._audit(conn, task_id, "workflow.reassigned",
                        {"handoff_id": handoff_id, "source_agent": writer,
                         "target_agent": candidate, "reason": why, "resume_state": resume})
            self._audit(conn, task_id, "handoff.created",
                        {"handoff_id": handoff_id, "source_agent": writer,
                         "target_agent": candidate, "reason": why})

    # ------------------------------------------------------- reconciliation
    def resolve_reconciliation(self, task_id, resolution):
        """Operator decision for an attempt whose external effect is unknown.

        ``applied``     -> the effect happened; never retry, fail with evidence;
        ``not_applied`` -> safe to retry the same phase.
        """
        self.ensure_writable()
        if resolution not in ("applied", "not_applied"):
            raise APIError(400, "INVALID_RECONCILIATION")
        with self.transaction() as conn:
            row = self._owned(conn, task_id)
            if row["state"] != "needs_reconciliation":
                raise APIError(409, "NOT_AWAITING_RECONCILIATION")
            now = self.clock()
            effects = conn.execute(
                "SELECT * FROM v231_side_effects WHERE task_id=? AND state IN ('unknown','intended')",
                (task_id,)).fetchall()
            last = conn.execute(
                "SELECT * FROM v231_leases WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (task_id,)).fetchone()
            for item in effects:
                resolve_effect(conn, item["effect_id"],
                               "confirmed_applied" if resolution == "applied" else "confirmed_absent",
                               now)
            if resolution == "applied":
                mark_fence(conn, task_id, FENCE_TERMINAL, now)
                self._audit(conn, task_id, "reconciliation.resolved",
                            {"resolution": resolution, "effects": len(effects)})
                self._terminal(conn, task_id, "EXTERNAL_EFFECT_APPLIED")
            else:
                if last is not None and last["phase"] == "review":
                    resume = "awaiting_review"
                elif last is not None and last["cycle"] > 1:
                    resume = "rework"
                else:
                    resume = "queued"
                mark_fence(conn, task_id, FENCE_IDLE, now)
                self._state(conn, task_id, resume)
                self._audit(conn, task_id, "reconciliation.resolved",
                            {"resolution": resolution, "effects": len(effects),
                             "resume_state": resume})
            return self.detail(task_id)

    # ------------------------------------------------------------- read views
    def _view(self, row):
        task_id = row["task_id"]
        task = self.engine.get(task_id)
        result = {key: row[key] for key in ("task_id", "title", "project", "state",
                                           "task_type", "cycle", "created_at", "updated_at")}
        result.update(revision=task["revision"], approval_required=bool(row["approval_required"]),
                      result=row["code"] if row["state"] == "succeeded" else None,
                      error=task["error"]["code"] if task["error"] else None)
        return result

    def listing(self):
        with self.transaction() as conn:
            return [self._view(row) for row in conn.execute(
                """SELECT w.* FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
                   WHERE w.project=? AND d.project=w.project ORDER BY w.created_at DESC LIMIT 200""",
                (PROJECT,))]

    def summary(self):
        with self.transaction() as conn:
            rows = conn.execute(
                """SELECT w.state,count(*) FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
                   WHERE w.project=? AND d.project=w.project GROUP BY w.state""", (PROJECT,))
            counts = {state: 0 for state in STATES}
            counts.update(dict(rows))
            return counts

    def _executions(self, conn, task_id):
        rows = conn.execute(
            "SELECT * FROM v23_executions WHERE task_id=? ORDER BY rowid", (task_id,)).fetchall()
        result = []
        for row in rows:
            item = {**dict(row), "duration_ms": round((row["finished_at"] - row["started_at"]) * 1000, 2)
                    if row["finished_at"] is not None else None,
                    "attempt_id": row["id"], "generation": 0, "lease_state": None}
            if self.reliability_ready:
                evidence = lease(conn, row["id"])
                if evidence is not None:
                    item["generation"] = evidence["generation"]
                    item["lease_state"] = evidence["state"]
            result.append(item)
        return result

    def detail(self, task_id):
        with self.transaction() as conn:
            task = self._view(self._owned(conn, task_id))
            rows = conn.execute(
                "SELECT * FROM v23_audit WHERE project=? AND task_id=? ORDER BY id", (PROJECT, task_id))
            handoffs = task_handoffs(conn, task_id) if self.reliability_ready else []
            blocker = None
            if self.reliability_ready:
                fence_row = fence(conn, task_id)
                if (fence_row is not None and task["state"] in ("awaiting_reassignment",
                                                                "needs_reconciliation")):
                    blocker = fence_row["blocker"]
            return {**task, "executions": self._executions(conn, task_id),
                    "audit": self._audit_view(rows), "handoffs": handoffs, "blocker": blocker}

    def audit(self):
        with self.transaction() as conn:
            rows = conn.execute(
                """SELECT a.* FROM v23_audit a WHERE a.project=? AND (a.task_id IS NULL OR EXISTS(
                   SELECT 1 FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
                   WHERE w.task_id=a.task_id AND w.project=a.project AND d.project=w.project))
                   ORDER BY a.id DESC LIMIT 300""", (PROJECT,))
            return self._audit_view(rows)

    @staticmethod
    def _audit_view(rows):
        return [{**dict(row), "detail": json.loads(row["detail"])} for row in rows]

    # ------------------------------------------------------------- scheduler
    def step(self, *, task_id=None, gateway_only=False):
        self.ensure_writable()
        work = self._claim(task_id=task_id, gateway_only=gateway_only) if gateway_only or task_id else self._claim()
        if work is None:
            return None
        try:
            outcome = self.adapter.execute(work)
        except TimeoutError:
            outcome = Outcome(error="EXECUTION_TIMEOUT")
        except Exception:
            outcome = Outcome(error="ADAPTER_ERROR")
        self._finish(work, outcome)
        try:
            return self.detail(work.task_id)
        except APIError as error:
            if error.status != 404:
                raise
            return None

    def _claim(self, agent_id=None, *, task_id=None, gateway_only=False):
        self.ensure_writable()
        with self.transaction() as conn:
            now = self.clock()
            for row in conn.execute(
                    "SELECT * FROM v231_leases WHERE state='leased' AND deadline<=? "
                    "ORDER BY deadline,rowid", (now,)).fetchall():
                self._resolve_lease(conn, row, Outcome(error="EXECUTION_TIMEOUT"),
                                    recovered="DEADLINE")
            self._reassign_pass(conn, now)
            sql = """SELECT w.* FROM v23_workflows w JOIN demo_tasks d ON d.task_id=w.task_id
                     WHERE w.project=? AND d.project=w.project
                     AND w.state IN ('queued','rework','awaiting_review')"""
            parameters = [PROJECT]
            if gateway_only:
                sql += """ AND EXISTS(SELECT 1 FROM v24_task_links l
                            WHERE l.task_id=w.task_id)"""
            if task_id is not None:
                sql += " AND w.task_id=?"
                parameters.append(task_id)
            queue = conn.execute(sql + " ORDER BY w.created_at,w.task_id", parameters).fetchall()
            for task in queue:
                phase = PENDING[task["state"]]
                agent = self.agents.match(conn, task, phase, only=agent_id)
                if agent is None:
                    continue
                task_id, cycle = task["task_id"], task["cycle"]
                if active_lease(conn, task_id) is not None:
                    continue
                if task["approval_required"] and task["writer_id"] is None:
                    worker_task = self.engine.get(task_id)
                    ok, error = self.engine.verify_approval(worker_task)
                    if not ok:
                        self._terminal(conn, task_id, error)
                        continue
                attempt = conn.execute(
                    """SELECT COALESCE(MAX(attempt),0)+1 FROM v23_executions
                       WHERE task_id=? AND phase=? AND cycle=?""", (task_id, phase, cycle)).fetchone()[0]
                now = self.clock()
                deadline = now + self.timeout
                attempt_id = uuid4().hex
                generation = next_generation(conn, task_id, now)
                insert_lease(conn, attempt_id, task_id, agent, phase, cycle, attempt, generation,
                             self.instance_id, self.owner_pid, deadline, now)
                attach_attempt(conn, task_id, attempt_id, now)
                conn.execute("""INSERT INTO v23_executions(id,task_id,agent_id,phase,cycle,attempt,
                              state,started_at,deadline) VALUES(?,?,?,?,?,?,?,?,?)""",
                             (attempt_id, task_id, agent, phase, cycle, attempt, "running", now, deadline))
                if phase == "write" and task["writer_id"] is None:
                    conn.execute("UPDATE v23_workflows SET writer_id=? WHERE task_id=?", (agent, task_id))
                if phase == "write":
                    accept_handoff(conn, task_id, agent, now)
                self._state(conn, task_id, "running")
                self._audit(conn, task_id, "execution.claimed",
                            {"execution_id": attempt_id, "attempt_id": attempt_id,
                             "generation": generation, "phase": phase, "cycle": cycle,
                             "attempt": attempt}, "agent:" + agent)
                work = Assignment(attempt_id, task_id, PROJECT, agent, phase, cycle, attempt,
                                  deadline, task["scenario"], task["code"] or "",
                                  generation=generation)
                return replace(work, lease=LeaseHandle(
                    self, attempt_id, generation, agent, task_id, phase, cycle))
        return None

    def _finish(self, work, outcome):
        with self.transaction() as conn:
            self._resolve(conn, work.id, outcome, getattr(work, "generation", None))

    # ------------------------------------------------------ lease operations
    def renew_lease(self, attempt_id, generation=None, agent_id=None, extend=None):
        self.ensure_writable()
        with self.transaction() as conn:
            now = self.clock()
            row = self._checked_lease(conn, attempt_id, generation, agent_id, now)
            if extend is None:
                extension = self.timeout
            else:
                if (not isinstance(extend, (int, float)) or isinstance(extend, bool)
                        or not 1 <= extend <= 3600):
                    raise APIError(400, "INVALID_LEASE_EXTENSION")
                extension = float(extend)
            deadline = now + extension
            conn.execute("UPDATE v231_leases SET deadline=?, heartbeat_at=?, renewals=renewals+1 "
                         "WHERE attempt_id=?", (deadline, now, attempt_id))
            if row["renewals"] == 0:
                self._audit(conn, row["task_id"], "execution.lease_renewed",
                            {"attempt_id": attempt_id, "generation": row["generation"],
                             "deadline": deadline}, "agent:" + row["agent_id"])
            return lease_view(lease(conn, attempt_id))

    def _checked_lease(self, conn, attempt_id, generation, agent_id, now):
        row = lease(conn, attempt_id)
        if row is None:
            raise APIError(404, "LEASE_NOT_FOUND")
        if row["state"] != "leased":
            raise APIError(409, "LEASE_NOT_ACTIVE")
        fence_row = fence(conn, row["task_id"])
        if (fence_row is None or fence_row["current_attempt"] != attempt_id
                or fence_row["generation"] != row["generation"]):
            raise APIError(409, "LEASE_FENCED")
        if generation is not None and int(generation) != row["generation"]:
            raise APIError(409, "LEASE_FENCED")
        if agent_id is not None and agent_id != row["agent_id"]:
            raise APIError(409, "LEASE_OWNER_MISMATCH")
        if now >= row["deadline"]:
            raise APIError(409, "LEASE_EXPIRED")
        return row

    def record_effect(self, attempt_id, generation, effect_key, kind, *, idempotent=True, detail=""):
        self.ensure_writable()
        if not isinstance(effect_key, str) or not EFFECT_KEY.fullmatch(effect_key):
            raise APIError(400, "INVALID_EFFECT")
        if not isinstance(kind, str) or not 1 <= len(kind) <= 64:
            raise APIError(400, "INVALID_EFFECT")
        if type(idempotent) is not bool or not isinstance(detail, str) or len(detail) > 200:
            raise APIError(400, "INVALID_EFFECT")
        with self.transaction() as conn:
            now = self.clock()
            row = self._checked_lease(conn, attempt_id, generation, None, now)
            existing = effect_row(conn, attempt_id, effect_key)
            if existing is not None:
                if existing["kind"] == kind and bool(existing["idempotent"]) == idempotent:
                    return effect_view(existing)
                raise APIError(409, "EFFECT_CONFLICT")
            if not idempotent:
                prior = conn.execute(
                    """SELECT 1 FROM v231_side_effects WHERE task_id=? AND effect_key=?
                       AND idempotent=0 AND state IN ('intended','applied','unknown','confirmed_applied')""",
                    (row["task_id"], effect_key)).fetchone()
                if prior is not None:
                    raise APIError(409, "EFFECT_REQUIRES_CONFIRMATION")
            insert_effect(conn, attempt_id, row["task_id"], row["generation"], effect_key,
                          kind, idempotent, detail, now)
            self._audit(conn, row["task_id"], "execution.effect_intended",
                        {"attempt_id": attempt_id, "effect_key": effect_key, "kind": kind,
                         "idempotent": idempotent}, "agent:" + row["agent_id"])
            return effect_view(effect_row(conn, attempt_id, effect_key))

    def confirm_effect(self, attempt_id, generation, effect_key):
        self.ensure_writable()
        with self.transaction() as conn:
            now = self.clock()
            row = self._checked_lease(conn, attempt_id, generation, None, now)
            existing = effect_row(conn, attempt_id, effect_key)
            if existing is None:
                raise APIError(404, "EFFECT_NOT_FOUND")
            if existing["state"] != "intended":
                raise APIError(409, "EFFECT_NOT_PENDING")
            resolve_effect(conn, existing["effect_id"], "applied", now)
            self._audit(conn, row["task_id"], "execution.effect_confirmed",
                        {"attempt_id": attempt_id, "effect_key": effect_key}, "agent:" + row["agent_id"])
            return effect_view(effect_row(conn, attempt_id, effect_key))

    # ------------------------------------------------------------- resolving
    def _resolve(self, conn, attempt_id, outcome, generation=None):
        row = conn.execute("SELECT * FROM v23_executions WHERE id=? AND state='running'",
                           (attempt_id,)).fetchone()
        evidence = lease(conn, attempt_id) if self.reliability_ready else None
        if row is None:
            self._reject_late(conn, attempt_id, evidence, "ALREADY_RESOLVED")
            return
        if evidence is None:
            if not self.reliability_ready:
                self._resolve_plain(conn, row, outcome)
                return
            now = self.clock()
            new_generation = next_generation(conn, row["task_id"], now)
            evidence = adopt_legacy_lease(conn, row, new_generation, now)
            attach_attempt(conn, row["task_id"], attempt_id, now)
            self._audit(conn, row["task_id"], "execution.lease_adopted",
                        {"attempt_id": attempt_id, "generation": new_generation})
        now = self.clock()
        if evidence["state"] != "leased":
            self._reject_late(conn, attempt_id, evidence, "LEASE_" + evidence["state"].upper())
            return
        fence_row = fence(conn, row["task_id"])
        if (fence_row is None or fence_row["current_attempt"] != attempt_id
                or fence_row["generation"] != evidence["generation"]):
            self._reject_live(conn, row, evidence, "STALE_ATTEMPT")
            return
        if generation is not None and int(generation) != evidence["generation"]:
            # A forged/stale fencing token must never damage the legitimate lease.
            self._audit(conn, row["task_id"], "execution.result_rejected",
                        {"attempt_id": attempt_id, "reason": "FENCED_RESULT",
                         "presented_generation": int(generation),
                         "current_generation": evidence["generation"]}, "system:scheduler")
            return
        self._resolve_lease(conn, evidence, outcome)

    def _reject_late(self, conn, attempt_id, evidence, reason):
        """Drop a result for an already resolved attempt.

        Recorded in the global audit only (task_id deliberately NULL) so an
        already-resolved task timeline stays exactly as it was; the execution row
        and task state are never touched.
        """
        if evidence is None:
            return
        self._audit(conn, None, "execution.result_rejected",
                    {"attempt_id": attempt_id, "reason": reason,
                     "lease_state": evidence["state"]})

    def _reject_live(self, conn, row, evidence, reason):
        now = self.clock()
        close_lease(conn, row["id"], "superseded", now, reason)
        conn.execute("UPDATE v23_executions SET state='failed', finished_at=?, error=? "
                     "WHERE id=? AND state='running'", (now, reason, row["id"]))
        self._audit(conn, row["task_id"], "execution.result_rejected",
                    {"attempt_id": row["id"], "reason": reason}, "system:scheduler")

    def _resolve_lease(self, conn, row, outcome, recovered=None):
        now = self.clock()
        attempt_id, task_id = row["attempt_id"], row["task_id"]
        phase, cycle, attempt = row["phase"], row["cycle"], row["attempt"]
        actor = "agent:" + row["agent_id"]
        if recovered is None and now >= row["deadline"]:
            recovered = "DEADLINE"
        if recovered == "DEADLINE":
            outcome = Outcome(error="EXECUTION_TIMEOUT")
        try:
            self._owned(conn, task_id)
        except APIError:
            close_lease(conn, attempt_id, "superseded", now, "TASK_SCOPE_CHANGED")
            conn.execute("UPDATE v23_executions SET state='failed', error=?, finished_at=? WHERE id=?",
                         ("TASK_SCOPE_CHANGED", now, attempt_id))
            mark_fence(conn, task_id, FENCE_TERMINAL, now)
            self._audit(conn, task_id, "execution.scope_denied",
                        {"execution_id": attempt_id}, actor)
            self._state(conn, task_id, "failed")
            return
        pending = unresolved_non_idempotent(conn, attempt_id)
        if outcome.error:
            for item in pending:
                resolve_effect(conn, item["effect_id"], "unknown", now)
        else:
            for item in conn.execute(
                    "SELECT * FROM v231_side_effects WHERE attempt_id=? AND state='intended'",
                    (attempt_id,)).fetchall():
                resolve_effect(conn, item["effect_id"], "applied", now)
        if outcome.error:
            status = {"EXECUTION_TIMEOUT": "timed_out",
                      "EXECUTION_INTERRUPTED": "interrupted"}.get(outcome.error, "failed")
        else:
            status = "changes_requested" if phase == "review" and not outcome.accepted else "succeeded"
        conn.execute("UPDATE v23_executions SET state=?,finished_at=?,output=?,error=? WHERE id=?",
                     (status, now, outcome.output if not outcome.error else None,
                      outcome.error or None, attempt_id))
        lease_state = {"timed_out": "timed_out", "failed": "failed",
                       "interrupted": "interrupted"}.get(status, "committed")
        close_lease(conn, attempt_id, lease_state, now, outcome.error or None)
        self._audit(conn, task_id, "execution." + status,
                    {"execution_id": attempt_id, "generation": row["generation"],
                     "phase": phase, "error": outcome.error or None}, actor)
        if outcome.error:
            if recovered:
                self._audit(conn, task_id, RECOVERY_EVENT.get(recovered, "execution.lease_closed"),
                            {"execution_id": attempt_id, "reason": outcome.error})
            elif outcome.error == "ADAPTER_ERROR":
                self._audit(conn, task_id, "execution.lease_closed",
                            {"execution_id": attempt_id, "reason": outcome.error})
            if pending:
                for item in pending:
                    self._audit(conn, task_id, "execution.effect_unknown",
                                {"attempt_id": attempt_id, "effect_key": item["effect_key"]})
                mark_fence(conn, task_id, FENCE_RECONCILIATION, now,
                           blocker="UNCONFIRMED_EXTERNAL_EFFECT")
                self._state(conn, task_id, "needs_reconciliation")
                self._audit(conn, task_id, "workflow.reconciliation_required",
                            {"attempt_id": attempt_id,
                             "effects": [item["effect_key"] for item in pending]})
                return
            if attempt >= ATTEMPTS:
                mark_fence(conn, task_id, FENCE_TERMINAL, now)
                self._terminal(conn, task_id, outcome.error, actor)
                return
            next_state = "awaiting_review" if phase == "review" else "rework" if cycle > 1 else "queued"
            event = "workflow.retry_scheduled"
        elif phase == "write":
            conn.execute("UPDATE v23_workflows SET code=? WHERE task_id=?", (outcome.output, task_id))
            next_state, event = "awaiting_review", "workflow.handoff"
        elif outcome.accepted:
            mark_fence(conn, task_id, FENCE_TERMINAL, now)
            self._terminal(conn, task_id, actor=actor)
            return
        elif cycle < CYCLES:
            conn.execute("UPDATE v23_workflows SET cycle=cycle+1 WHERE task_id=?", (task_id,))
            next_state, event = "rework", "workflow.rework_requested"
        else:
            mark_fence(conn, task_id, FENCE_TERMINAL, now)
            self._terminal(conn, task_id, "REVIEW_REJECTED", actor)
            return
        mark_fence(conn, task_id, FENCE_IDLE, now)
        self._state(conn, task_id, next_state)
        self._audit(conn, task_id, event,
                    {"next_state": next_state, "execution_id": attempt_id}, actor)

    def _resolve_plain(self, conn, row, outcome):
        """Pre-0004 fallback used only when reliability evidence is unavailable."""
        task_id, actor = row["task_id"], "agent:" + row["agent_id"]
        now = self.clock()
        try:
            self._owned(conn, task_id)
        except APIError:
            conn.execute("UPDATE v23_executions SET state='failed', error=?, finished_at=? WHERE id=?",
                         ("TASK_SCOPE_CHANGED", now, row["id"]))
            self._audit(conn, task_id, "execution.scope_denied", {"execution_id": row["id"]}, actor)
            self._state(conn, task_id, "failed")
            return
        if now >= row["deadline"]:
            outcome = Outcome(error="EXECUTION_TIMEOUT")
        phase, cycle = row["phase"], row["cycle"]
        if outcome.error:
            status = "timed_out" if outcome.error == "EXECUTION_TIMEOUT" else "failed"
        else:
            status = "changes_requested" if phase == "review" and not outcome.accepted else "succeeded"
        conn.execute("UPDATE v23_executions SET state=?,finished_at=?,output=?,error=? WHERE id=?",
                     (status, now, outcome.output if not outcome.error else None,
                      outcome.error or None, row["id"]))
        self._audit(conn, task_id, "execution." + status,
                    {"execution_id": row["id"], "phase": phase, "error": outcome.error or None}, actor)
        if outcome.error:
            if row["attempt"] >= ATTEMPTS:
                self._terminal(conn, task_id, outcome.error, actor)
                return
            next_state = "awaiting_review" if phase == "review" else "rework" if cycle > 1 else "queued"
            event = "workflow.retry_scheduled"
        elif phase == "write":
            conn.execute("UPDATE v23_workflows SET code=? WHERE task_id=?", (outcome.output, task_id))
            next_state, event = "awaiting_review", "workflow.handoff"
        elif outcome.accepted:
            self._terminal(conn, task_id, actor=actor)
            return
        elif cycle < CYCLES:
            conn.execute("UPDATE v23_workflows SET cycle=cycle+1 WHERE task_id=?", (task_id,))
            next_state, event = "rework", "workflow.rework_requested"
        else:
            self._terminal(conn, task_id, "REVIEW_REJECTED", actor)
            return
        self._state(conn, task_id, next_state)
        self._audit(conn, task_id, event, {"next_state": next_state, "execution_id": row["id"]}, actor)

    def _terminal(self, conn, task_id, error=None, actor="system:scheduler"):
        marker = ACTOR.set(actor)
        try:
            task = self.engine.claim(task_id)
            if error:
                self.engine.fail(task_id, task["revision"], error)
            else:
                row = self._owned(conn, task_id)
                self.engine.complete(task_id, task["revision"], {
                    "exit_code": 0, "agent_id": row["writer_id"], "message": "Mock review accepted",
                    "credential_audit_id": None, "approval_id": task["approval_ref"],
                    "simulated": True, "usage": {"input_tokens": 0, "output_tokens": 0, "cost_micros": 0},
                })
            state = "failed" if error else "succeeded"
            self._state(conn, task_id, state)
            if self.reliability_ready:
                mark_fence(conn, task_id, FENCE_TERMINAL, self.clock())
            self._audit(conn, task_id, "workflow." + state, {"error": error}, actor)
        finally:
            ACTOR.reset(marker)